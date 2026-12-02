"""In-memory stand-in for the Zoho Invoice v3 API, for tests.

It follows the request and response shapes in Zoho's API reference
(https://www.zoho.com/invoice/api/v3/). It is not Zoho: it proves the CLI's
own logic, not that Zoho accepts every call.
"""

from __future__ import annotations

import datetime as dt
import json
import re
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ORG_ID = "10234695"
REFRESH_TOKEN = "refresh-ok"


class MockZoho:
    def __init__(self, page_size=200):
        self.page_size = page_size
        self.contacts, self.invoices, self.items = {}, {}, {}
        self.payments, self.emails, self.attachments, self.calls = [], [], {}, []
        self.portal_invites = []
        self.token_refreshes = 0
        self.valid_tokens = set()
        self._next_id = 982000000001000
        self.organization = {
            "organization_id": ORG_ID,
            "name": "Groundwork Security & Compliance",
            "contact_name": "Jon Example",
            "email": "billing@example.com",
            "phone": "555-0100",
            "fax": " ",
            "address": {
                "street_address1": "100 Example Street",
                "street_address2": " ",
                "city": "Belleville",
                "state": "IL",
                "country": "U.S.A",
                "zip": "62220",
            },
        }
        mock = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _handle(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                status, payload = mock.dispatch(self.command, self.path, self.headers, raw)
                body = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST = do_PUT = do_DELETE = _handle

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def start(self):
        self.thread.start()
        return self

    def stop(self):
        self.server.shutdown()
        self.server.server_close()

    def env(self, cache_dir) -> dict:
        return {
            "ZOHO_CLIENT_ID": "client-id",
            "ZOHO_CLIENT_SECRET": "client-secret",
            "ZOHO_REFRESH_TOKEN": REFRESH_TOKEN,
            "ZOHO_ACCOUNTS_BASE": self.base,
            "ZOHO_API_BASE": f"{self.base}/invoice/v3",
            "GW_BILLING_CACHE": str(cache_dir),
        }

    # -- plumbing -----------------------------------------------------------

    def new_id(self) -> str:
        self._next_id += 1
        return str(self._next_id)

    @staticmethod
    def ok(message="success", **extra):
        return 200, {"code": 0, "message": message, **extra}

    @staticmethod
    def fail(status, code, message):
        return status, {"code": code, "message": message}

    def dispatch(self, method, target, headers, raw):
        url = urllib.parse.urlsplit(target)
        query = {k: v[-1] for k, v in urllib.parse.parse_qs(url.query).items()}
        path = url.path
        if path == "/oauth/v2/token":
            form = {k: v[-1] for k, v in urllib.parse.parse_qs(raw.decode()).items()}
            if form.get("refresh_token") != REFRESH_TOKEN or form.get("grant_type") != "refresh_token":
                return 200, {"error": "invalid_code"}
            self.token_refreshes += 1
            token = f"access-{self.token_refreshes}"
            self.valid_tokens.add(token)
            return 200, {"access_token": token, "expires_in": 3600, "token_type": "Bearer"}
        if not path.startswith("/invoice/v3/"):
            return self.fail(404, 5, "Invalid URL Passed")
        path = path[len("/invoice/v3") :]
        self.calls.append((method, path, query))
        auth = headers.get("Authorization", "")
        if not auth.startswith("Zoho-oauthtoken ") or auth.split(" ", 1)[1] not in self.valid_tokens:
            return self.fail(401, 57, "You are not authorized to perform this operation")
        if path == "/organizations" and method == "GET":
            return self.ok(organizations=[self.organization])
        if headers.get("X-com-zoho-invoice-organizationid") != ORG_ID:
            return self.fail(400, 6, "The organization_id is missing or invalid")
        content_type = headers.get("Content-Type", "")
        body = None
        if raw and content_type.startswith("application/json"):
            body = json.loads(raw.decode())
        for pattern, verb, handler in self.routes():
            match = re.fullmatch(pattern, path)
            if match and verb == method:
                return handler(*match.groups(), query=query, body=body, raw=raw, content_type=content_type)
        return self.fail(404, 5, f"Invalid URL Passed: {method} {path}")

    def routes(self):
        return [
            (r"/organizations/(\d+)", "GET", self.get_organization),
            (r"/contacts", "GET", self.list_contacts),
            (r"/contacts", "POST", self.create_contact),
            (r"/contacts/(\d+)", "GET", self.get_contact),
            (r"/contacts/(\d+)", "PUT", self.update_contact),
            (r"/contacts/(\d+)/portal/enable", "POST", self.enable_portal),
            (r"/items", "GET", self.list_items),
            (r"/items", "POST", self.create_item),
            (r"/invoices", "GET", self.list_invoices),
            (r"/invoices", "POST", self.create_invoice),
            (r"/invoices/(\d+)", "GET", self.get_invoice),
            (r"/invoices/(\d+)", "PUT", self.update_invoice),
            (r"/invoices/(\d+)", "DELETE", self.delete_invoice),
            (r"/invoices/(\d+)/status/sent", "POST", self.mark_sent),
            (r"/invoices/(\d+)/attachment", "POST", self.attach),
            (r"/invoices/(\d+)/attachment", "DELETE", self.detach),
            (r"/invoices/(\d+)/email", "POST", self.email_invoice),
            (r"/customerpayments", "POST", self.create_payment),
        ]

    def paginate(self, key, rows, query):
        page = int(query.get("page", 1))
        size = min(int(query.get("per_page", 200)), self.page_size)
        chunk = rows[(page - 1) * size : page * size]
        context = {"page": page, "per_page": size, "has_more_page": page * size < len(rows)}
        return self.ok(**{key: chunk}, page_context=context)

    # -- organizations, contacts, items -------------------------------------

    def get_organization(self, org_id, **_):
        if org_id != ORG_ID:
            return self.fail(404, 1002, "Organization does not exist.")
        return self.ok(organization=self.organization)

    def list_contacts(self, query, **_):
        rows = [
            {
                "contact_id": c["contact_id"],
                "contact_name": c["contact_name"],
                "company_name": c["company_name"],
                "contact_type": "customer",
                "status": c["status"],
                "outstanding_receivable_amount": self.outstanding(c["contact_id"]),
            }
            for c in self.contacts.values()
        ]
        return self.paginate("contacts", rows, query)

    def outstanding(self, contact_id):
        return sum(
            inv["balance"]
            for inv in self.invoices.values()
            if inv["customer_id"] == contact_id and inv["status"] not in ("draft", "void")
        )

    def contact_view(self, contact):
        return {**contact, "outstanding_receivable_amount": self.outstanding(contact["contact_id"])}

    def create_contact(self, body, **_):
        if not body or not body.get("contact_name"):
            return self.fail(400, 4, "Invalid value passed for contact_name")
        contact_id = self.new_id()
        persons = []
        for person in body.get("contact_persons", []):
            persons.append(
                {
                    "contact_person_id": self.new_id(),
                    "first_name": person.get("first_name", " "),
                    "last_name": person.get("last_name", " "),
                    "email": person.get("email", " "),
                    "is_primary_contact": bool(person.get("is_primary_contact")),
                }
            )
        terms = int(body.get("payment_terms", 0))
        self.contacts[contact_id] = {
            "contact_id": contact_id,
            "contact_name": body["contact_name"],
            "company_name": body.get("company_name", " "),
            "contact_type": "customer",
            "status": "active",
            "payment_terms": terms,
            "payment_terms_label": body.get("payment_terms_label") or (f"Net {terms}" if terms else "Due on Receipt"),
            "billing_address": body.get("billing_address", {"address": " ", "city": " ", "state": " ", "zip": " "}),
            "contact_persons": persons,
            "notes": body.get("notes", " "),
        }
        return 201, {"code": 0, "message": "The contact has been added.", "contact": self.contact_view(self.contacts[contact_id])}

    def get_contact(self, contact_id, **_):
        if contact_id not in self.contacts:
            return self.fail(404, 1002, "Contact does not exist.")
        return self.ok(contact=self.contact_view(self.contacts[contact_id]))

    def update_contact(self, contact_id, body, **_):
        if contact_id not in self.contacts:
            return self.fail(404, 1002, "Contact does not exist.")
        contact = self.contacts[contact_id]
        for key in ("contact_name", "notes", "payment_terms", "payment_terms_label"):
            if key in body:
                contact[key] = body[key]
        return self.ok("Contact information has been saved.", contact=self.contact_view(contact))

    def enable_portal(self, contact_id, body, **_):
        ids = [p.get("contact_person_id") for p in (body or {}).get("contact_persons", [])]
        known = {p["contact_person_id"] for p in self.contacts[contact_id]["contact_persons"]}
        if not ids or not set(ids) <= known:
            return self.fail(400, 4, "Invalid value passed for contact_persons")
        self.portal_invites.append((contact_id, ids))
        return self.ok("Client Portal preferences have been updated")

    def list_items(self, query, **_):
        rows = [i for i in self.items.values() if not query.get("name") or i["name"] == query["name"]]
        return self.paginate("items", rows, query)

    def create_item(self, body, **_):
        if not body or not body.get("name") or "rate" not in body:
            return self.fail(400, 4, "Invalid value passed for name or rate")
        item_id = self.new_id()
        self.items[item_id] = {"item_id": item_id, "name": body["name"], "rate": body["rate"], "status": "active"}
        return 201, {"code": 0, "message": "The item has been added.", "item": self.items[item_id]}

    # -- invoices -----------------------------------------------------------

    def build_lines(self, incoming, existing=()):
        kept = {line["line_item_id"]: line for line in existing}
        lines = []
        for line in incoming:
            if not line.get("item_id") or line["item_id"] not in self.items:
                raise ValueError("Invalid value passed for item_id")
            if "rate" not in line or "quantity" not in line:
                raise ValueError("rate and quantity are required")
            line_id = line.get("line_item_id")
            if line_id and line_id not in kept:
                raise ValueError("Invalid value passed for line_item_id")
            lines.append(
                {
                    "line_item_id": line_id or self.new_id(),
                    "item_id": line["item_id"],
                    "name": line.get("name") or self.items[line["item_id"]]["name"],
                    "description": line.get("description", " "),
                    "item_order": line.get("item_order", len(lines)),
                    "rate": line["rate"],
                    "quantity": line["quantity"],
                    "unit": line.get("unit", " "),
                    "item_total": round(line["rate"] * line["quantity"], 2),
                }
            )
        lines.sort(key=lambda line: line["item_order"])
        return lines

    def recompute(self, invoice):
        invoice["sub_total"] = invoice["total"] = round(sum(l["item_total"] for l in invoice["line_items"]), 2)
        invoice["balance"] = round(invoice["total"] - invoice["payment_made"], 2)
        due = dt.date.fromisoformat(invoice["date"]) + dt.timedelta(days=max(invoice["payment_terms"], 0))
        invoice["due_date"] = due.isoformat()

    def list_invoices(self, query, **_):
        rows = []
        for invoice in self.invoices.values():
            if query.get("invoice_number") and invoice["invoice_number"] != query["invoice_number"]:
                continue
            if query.get("customer_id") and invoice["customer_id"] != query["customer_id"]:
                continue
            if query.get("date_start") and invoice["date"] < query["date_start"]:
                continue
            if query.get("date_end") and invoice["date"] > query["date_end"]:
                continue
            if query.get("status") and query["status"] != "unpaid" and invoice["status"] != query["status"]:
                continue
            rows.append({k: v for k, v in invoice.items() if k not in ("line_items", "notes", "terms")})
        return self.paginate("invoices", rows, query)

    def create_invoice(self, query, body, **_):
        if not body or body.get("customer_id") not in self.contacts:
            return self.fail(400, 4, "Invalid value passed for customer_id")
        number = body.get("invoice_number")
        if number and query.get("ignore_auto_number_generation") != "true":
            return self.fail(400, 4097, "Invoice number auto-generation is enabled; it cannot be set manually.")
        if not number:
            number = f"INV-{len(self.invoices) + 1:06d}"
        if any(inv["invoice_number"] == number for inv in self.invoices.values()):
            return self.fail(400, 1001, f"Invoice {number} already exists.")
        if not body.get("line_items"):
            return self.fail(400, 4, "Add at least one line item.")
        try:
            lines = self.build_lines(body["line_items"])
        except ValueError as error:
            return self.fail(400, 4, str(error))
        contact = self.contacts[body["customer_id"]]
        invoice_id = self.new_id()
        invoice = {
            "invoice_id": invoice_id,
            "invoice_number": number,
            "date": body.get("date") or dt.date.today().isoformat(),
            "status": "draft",
            "payment_terms": int(body.get("payment_terms", contact["payment_terms"])),
            "payment_terms_label": body.get("payment_terms_label") or contact["payment_terms_label"],
            "customer_id": contact["contact_id"],
            "customer_name": contact["contact_name"],
            "contact_persons": body.get("contact_persons", []),
            "line_items": lines,
            "payment_made": 0,
            "credits_applied": 0,
            "is_emailed": False,
            "has_attachment": False,
            "attachment_name": " ",
            "billing_address": contact["billing_address"],
            "notes": body.get("notes", " "),
            "terms": body.get("terms", " "),
            "payment_options": body.get("payment_options", {"payment_gateways": []}),
            "invoice_url": f"https://invoice.zoho.com/portal/example/secure?CInvoiceID={invoice_id}",
        }
        self.recompute(invoice)
        self.invoices[invoice_id] = invoice
        return 201, {"code": 0, "message": "The invoice has been created.", "invoice": invoice}

    def get_invoice(self, invoice_id, **_):
        if invoice_id not in self.invoices:
            return self.fail(404, 1002, "Invoice does not exist.")
        return self.ok(invoice=self.invoices[invoice_id])

    def update_invoice(self, invoice_id, body, **_):
        if invoice_id not in self.invoices:
            return self.fail(404, 1002, "Invoice does not exist.")
        invoice = self.invoices[invoice_id]
        if not body or body.get("customer_id") != invoice["customer_id"]:
            return self.fail(400, 4, "Invalid value passed for customer_id")
        if "line_items" in body:
            if not body["line_items"]:
                return self.fail(400, 4, "Add at least one line item.")
            try:
                invoice["line_items"] = self.build_lines(body["line_items"], invoice["line_items"])
            except ValueError as error:
                return self.fail(400, 4, str(error))
        for key in ("notes", "terms", "date"):
            if key in body:
                invoice[key] = body[key]
        self.recompute(invoice)
        return self.ok("Invoice information has been updated.", invoice=invoice)

    def delete_invoice(self, invoice_id, **_):
        if invoice_id not in self.invoices:
            return self.fail(404, 1002, "Invoice does not exist.")
        if self.invoices[invoice_id]["payment_made"]:
            return self.fail(400, 1040, "Invoices which have payments cannot be deleted.")
        del self.invoices[invoice_id]
        return self.ok("The invoice has been deleted.")

    def mark_sent(self, invoice_id, **_):
        self.invoices[invoice_id]["status"] = "sent"
        return self.ok("Invoice status has been changed to Sent.")

    def attach(self, invoice_id, query, raw, content_type, **_):
        if invoice_id not in self.invoices:
            return self.fail(404, 1002, "Invoice does not exist.")
        match = re.search(r"boundary=(\S+)", content_type)
        if not content_type.startswith("multipart/form-data") or not match:
            return self.fail(400, 4, "The file is missing.")
        part = raw.split(b"--" + match.group(1).encode())[1]
        head, _, content = part.partition(b"\r\n\r\n")
        disposition = head.decode()
        name = re.search(r'filename="([^"]+)"', disposition)
        if 'name="attachment"' not in disposition or not name:
            return self.fail(400, 4, "The file is missing.")
        if not name.group(1).lower().endswith((".pdf", ".png", ".jpg", ".jpeg", ".gif", ".bmp")):
            return self.fail(400, 4, "This file type is not supported.")
        self.attachments[invoice_id] = {
            "file_name": name.group(1),
            "content": content[:-2] if content.endswith(b"\r\n") else content,
            "can_send_in_mail": query.get("can_send_in_mail") == "true",
        }
        invoice = self.invoices[invoice_id]
        invoice["has_attachment"], invoice["attachment_name"] = True, name.group(1)
        return self.ok("Your file has been successfully attached to the invoice.")

    def detach(self, invoice_id, **_):
        self.attachments.pop(invoice_id, None)
        invoice = self.invoices[invoice_id]
        invoice["has_attachment"], invoice["attachment_name"] = False, " "
        return self.ok("Your file is no longer attached to the invoice.")

    def email_invoice(self, invoice_id, query, body, **_):
        if invoice_id not in self.invoices:
            return self.fail(404, 1002, "Invoice does not exist.")
        if not body or not body.get("to_mail_ids"):
            return self.fail(400, 4, "Invalid value passed for to_mail_ids")
        invoice = self.invoices[invoice_id]
        attachment = self.attachments.get(invoice_id)
        self.emails.append(
            {
                "invoice_number": invoice["invoice_number"],
                "to": body["to_mail_ids"],
                "cc": body.get("cc_mail_ids", []),
                "subject": body.get("subject", ""),
                "body": body.get("body", ""),
                "attachment": attachment["file_name"]
                if attachment and attachment["can_send_in_mail"] and query.get("send_attachment") == "true"
                else None,
            }
        )
        invoice["is_emailed"] = True
        if invoice["status"] == "draft":
            invoice["status"] = "sent"
        return self.ok("Your invoice has been sent.")

    def create_payment(self, body, **_):
        if not body or body.get("customer_id") not in self.contacts:
            return self.fail(400, 4, "Invalid value passed for customer_id")
        if not body.get("payment_mode") or not body.get("invoices"):
            return self.fail(400, 4, "payment_mode and invoices are required")
        applied = 0
        for item in body["invoices"]:
            invoice = self.invoices.get(item.get("invoice_id"))
            if invoice is None or invoice["customer_id"] != body["customer_id"]:
                return self.fail(400, 4, "Invalid value passed for invoice_id")
            if item["amount_applied"] > invoice["balance"] + 1e-9:
                return self.fail(400, 24016, "The amount entered is more than the balance due.")
            applied += item["amount_applied"]
        if abs(applied - body["amount"]) > 1e-9:
            return self.fail(400, 4, "Amount applied does not match the payment amount.")
        for item in body["invoices"]:
            invoice = self.invoices[item["invoice_id"]]
            invoice["payment_made"] = round(invoice["payment_made"] + item["amount_applied"], 2)
            self.recompute(invoice)
            invoice["status"] = "paid" if invoice["balance"] == 0 else "partially_paid"
        payment = {"payment_id": self.new_id(), **body}
        self.payments.append(payment)
        return 201, {"code": 0, "message": "The payment has been created.", "payment": payment}


if __name__ == "__main__":
    # Try the CLI without a Zoho account: run this, then paste the exports it prints.
    import tempfile
    import time

    server = MockZoho().start()
    for key, value in server.env(tempfile.mkdtemp(prefix="gw-billing-")).items():
        print(f"export {key}='{value}'")
    print("# Stand-in Zoho is running; data is lost when it stops. Ctrl-C to stop.", flush=True)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        server.stop()
