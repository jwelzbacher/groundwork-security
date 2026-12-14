# Billing

Hours get logged here during the month. At month end, each client is emailed an invoice. [Zoho Invoice](https://www.zoho.com/invoice/) holds the clients, the invoices, the payments, and the client portal. This repository only holds the tooling, because it is public: no client names, no rates, and no bank details belong in it.

```bash
python3 billing/billing.py <command>
```

Python 3.11 or newer, no packages to install. Rendering the branded PDF needs Google Chrome (or set `CHROME_BIN`).

## The monthly cycle

**During the month**, say what was completed. In Cursor that is a sentence; the same thing from a terminal is:

```bash
python3 billing/billing.py log "Northfield Health" \
  --date 2026-11-04 --hours 4 \
  --desc "Hosting platform review, auditor email, feedback on the QA vendor call"
```

A week of work can go in as one JSON list (`--file week.json`, or `--file -` to read it from stdin):

```json
[
  {"client": "Northfield Health", "date": "2026-11-02", "end": "2026-11-03", "hours": 6,
   "desc": "Security awareness training follow-up, evidence screenshots, vendor reviews"},
  {"client": "Acme Robotics", "date": "2026-11-05", "hours": 2.5,
   "desc": "SOC 2 readiness kickoff and scoping"}
]
```

Each entry needs the client, the date the work was done, the hours, and a description written the way the client should read it. `--end` covers work spread over several days within one month. Hours land on one draft invoice per client per month, numbered from the client's billing code: code `NH` in November 2026 becomes `NH2611`. Repeating an entry that is already on the draft skips it, so logging the same week twice does not double-bill.

**At month end:**

```bash
python3 billing/billing.py month-end            # preview, sends nothing
python3 billing/billing.py month-end --send     # email each draft
```

Until the 20th this means the previous month; from the 21st it means the current month. `--month 2026-11` picks one explicitly. Each email attaches the branded PDF, lists the hours and the total, and includes the client's payment instructions. Zoho marks the invoice sent. Every email is copied to the email address on the Zoho organization profile, so the sent invoice lands in your own inbox too; `--no-copy` leaves it off.

Zoho attaches its own PDF as well unless Settings → Preferences → General → **Attach PDF file with the link while emailing the invoice & quote** is unchecked. Leave it unchecked so the branded PDF is the only one the client receives.

**When a payment arrives** outside Zoho, for example an ACH deposit from a client's payroll system:

```bash
python3 billing/billing.py paid NH2611 --date 2026-12-04 --ref "ACH 4471"
```

That records the full balance. `--amount` records a partial payment, and the remainder stays open.

## How clients pay

Most clients pay by ACH from their own payroll or accounts payable system. Their invoices carry the bank details, and nothing else is required of them. The deposit is recorded with `paid` once it shows up.

A client that needs a payment link is set to pay online:

```bash
python3 billing/billing.py client-set "Acme Robotics" --payment online
python3 billing/billing.py portal-invite "Acme Robotics"
```

Their invoice email then carries a secure link, and the same invoice appears in the client portal, where they pay by bank debit (ACH) or card and can see every past invoice, payment, and statement. ACH through the portal has to be switched on per client in Zoho: open the customer, and under Other Details enable **Allow this customer to pay via their bank account**.

Zoho Invoice charges nothing on top. The money processor does, and it deducts its fee from the payout rather than adding it to the invoice. With Zoho Payments in the US, as published on [their pricing page](https://www.zoho.com/us/payments/pricing/): cards are 2.9% + 30¢, and ACH direct debit is 0.8% capped at $5. There is no way to take a card payment at no cost — the card networks charge the processor. Zoho Payments can add a compliant card surcharge through its Yeeld integration so the client covers the card fee, but the surcharge is capped at the processing rate, some states restrict it (California in particular), and Yeeld bills a percentage of the surcharge collected. ACH stays unsurcharged, which is the cheaper path to offer alongside it.

## Seeing invoices

```bash
python3 billing/billing.py invoices                  # everything, with totals
python3 billing/billing.py invoices "Northfield"     # one client
python3 billing/billing.py invoices --status unpaid
python3 billing/billing.py show NH2611               # one invoice, line by line
python3 billing/billing.py pdf NH2611                # branded PDF, nothing sent
```

`show` numbers the lines. Correct a draft with `edit NH2611 --line 2 --hours 3.5` or `remove NH2611 --line 2`. A draft with no lines left is deleted. Once an invoice has been sent, Zoho keeps it as the record: further work in that month goes on a follow-up invoice (`log --supplemental`, numbered `NH2611-2`), and a sent invoice is corrected in Zoho itself.

Clients see their own history in the Zoho customer portal: invoices, payments, and statements, each downloadable. They only get in by invitation, which `portal-invite` sends.

## One-time setup

### 1. Zoho Invoice

Create the organization at [zoho.com/invoice](https://www.zoho.com/us/invoice/) on the US data center, so the app opens at `invoice.zoho.com`. The free plan allows 500 invoices a year, 2 users, and 3 projects, which is ample here because time is tracked on the invoice rather than in Zoho's projects. The allowance resets on the anniversary of the organization, and Settings → Usage Stats shows what remains.

In the organization profile, set the name, the address, `jon@groundworksec.com`, and the phone number. These print in the From block of every invoice. Confirm the verification message Zoho sends, so invoice email comes from that address rather than a Zoho address.

### 2. API access

Zoho uses OAuth, and a Self Client is the right kind since only you use this.

1. Open [accounts.zoho.com/developerconsole](https://accounts.zoho.com/developerconsole).
2. Add a client of type **Self Client**. Note the Client ID and Client Secret.
3. On the Self Client, generate a code with this scope and a short expiry:

```
ZohoInvoice.contacts.CREATE,ZohoInvoice.contacts.READ,ZohoInvoice.contacts.UPDATE,ZohoInvoice.invoices.CREATE,ZohoInvoice.invoices.READ,ZohoInvoice.invoices.UPDATE,ZohoInvoice.invoices.DELETE,ZohoInvoice.customerpayments.CREATE,ZohoInvoice.settings.CREATE,ZohoInvoice.settings.READ
```

4. The code expires in about a minute. Exchange it immediately:

```bash
curl -s -X POST https://accounts.zoho.com/oauth/v2/token \
  -d "code=$ZOHO_GRANT_CODE" \
  -d "client_id=$ZOHO_CLIENT_ID" \
  -d "client_secret=$ZOHO_CLIENT_SECRET" \
  -d "grant_type=authorization_code"
```

The response contains `refresh_token`. That is the credential worth keeping: access tokens expire after an hour and the CLI renews them on its own. If Zoho answers `invalid_redirect_uri`, repeat the request with `-d "redirect_uri=..."` using the URI registered on the client. Generating a new code issues a new refresh token, and Zoho only keeps the most recent 20.

### 3. Credentials

Add these as Cursor secrets for this repository's cloud agents. In a terminal of your own, export them in the shell instead. Never commit them, and never paste them into the chat.

| Name | Value |
|---|---|
| `ZOHO_CLIENT_ID` | from the Self Client |
| `ZOHO_CLIENT_SECRET` | from the Self Client |
| `ZOHO_REFRESH_TOKEN` | from the token exchange |
| `ZOHO_ORG_ID` | only needed when the account has more than one organization |
| `GW_REMIT_TO` | bank details printed on every invoice; separate lines with `\n` |
| `GW_PORTAL_URL` | the customer portal address, once it exists |
| `ZOHO_PAYMENT_GATEWAY` | the gateway name for clients who pay online, once one is connected |
| `ZOHO_DC` | defaults to `com`; only set it if the organization is on another data center |

`GW_REMIT_TO` looks like this:

```
Bank: Example Bank\n123 Example Street, Belleville, IL 62220\nRouting number: 000000000\nAccount number: 0000000000
```

Then check the connection:

```bash
python3 billing/billing.py doctor
```

It reports the organization it reached and anything still missing.

### 4. Clients

```bash
python3 billing/billing.py client-add \
  --name "Northfield Health, Inc." --code NH --rate 95 \
  --service "Cybersecurity consulting services per the consulting agreement dated January 5, 2026, billed at \$95 per hour." \
  --email "Ana Diaz <ap@northfield.example>" \
  --address "400 Sample Avenue" --city Springfield --state MA --zip 01103
```

`--code` is two to eight letters or digits and becomes the invoice number prefix. The first `--email` is the primary contact, and it can be repeated for accounts payable. `--terms` is net days, 15 by default. The rate, code, and service line are kept in the client's record inside Zoho, so they survive on any machine. `client-set` changes them later; a new rate applies to hours logged from then on, and lines already on a draft keep the rate they were logged at.

`python3 billing/billing.py clients` lists everyone with their rate, terms, payment method, outstanding balance, and billing contacts.

### 5. Online payments and the portal

1. In Zoho Invoice, go to Settings → Online Payments → **Zoho Payments** → Set Up Now, and finish the business verification. Activation can take a few business days.
2. Email support@zohopay.com and ask for ACH direct debit. Card payments work without that request.
3. For each client that should pay online, enable **Allow this customer to pay via their bank account** on their customer page, then run `client-set --payment online`.
4. Under Settings → Preferences → Portal, turn the portal on. The options worth enabling are email notification of portal activity, and letting customers view and pay invoices.
5. `portal-invite "Client"` sends the invitation. The client sets a password from that email.
6. Run `python3 billing/billing.py gateways` and set `ZOHO_PAYMENT_GATEWAY` to the name it prints, so new invoices for online clients offer that way to pay.

### 6. The website

Once the portal has an address (Settings → Preferences → Portal shows it):

```bash
python3 billing/publish_portal_page.py \
  --portal-url https://invoice.zoho.com/portal/your-portal \
  --online-payments
```

This writes `public/billing.html`, which is served at `/billing`, and adds a Client billing link to the home page footer. Leave off `--online-payments` until a gateway is actually accepting payments. Review the diff and commit it. Merging it to `main` deploys the site (see Firebase Hosting in the top-level README).

The page is deliberately not in the repository yet. It would only point somewhere that does not exist.

## Commands

| Command | Effect |
|---|---|
| `doctor` | Test the connection and list anything unconfigured |
| `clients` | List clients, rates, terms, payment method, balances |
| `client-add` | Create a client |
| `client-set` | Change a client's code, rate, service line, terms, or payment method |
| `log` | Add completed work to that month's draft invoice |
| `show` | Print an invoice with numbered lines |
| `edit --line N` | Change a line on a draft |
| `remove --line N` | Remove a line from a draft |
| `pdf` | Render the branded PDF without sending anything |
| `month-end` | Preview the month's drafts; `--send` emails them |
| `invoices` | History, optionally one client, status, or year |
| `paid` | Record a payment that arrived outside Zoho |
| `portal-invite` | Email a client their portal invitation |
| `gateways` | Show the payment gateway names Zoho uses |

`show`, `edit`, `remove`, and `pdf` take either an invoice number (`NH2611`) or a client plus `--month 2026-11`.

## Layout of the invoice

`billing/template/` is the letter-size invoice: the Groundwork mark, the From and Bill-to blocks, the service line, then one row per piece of work with its date, hours, rate, and amount, and the total due. Bank details go on the left and the online payment link, when there is one, on the right. An invoice that runs long continues on the next page with the same header and footer. `billing/sample/Groundwork-Invoice-Sample.pdf` is a rendered example, built from fictional data in `sample-invoice.json`. Regenerate it with:

```bash
python3 billing/invoice_pdf.py billing/sample/sample-invoice.json billing/sample/Groundwork-Invoice-Sample.pdf
```

## Notes and limits

- The free plan allows 1,000 API requests a day and 100 per minute. A normal month uses a few dozen.
- An entry dated in the future, or one whose hours could not fit in its days, is rejected before anything is written.
- Logging the same date and description again skips it. Rephrase the description, or edit the line, to add more hours.
- Work spanning two months has to be split, since each month is its own invoice.
- The access token is cached under `~/.cache/groundwork-billing/` with permissions limited to the owner. `GW_BILLING_CACHE` moves it.
- `billing/out/` holds PDFs that were rendered locally. It is gitignored.
- `python3 -m unittest discover -s billing/tests` runs the tests against an in-memory stand-in for the Zoho API, so they make no network calls. `python3 billing/tests/mock_zoho.py` runs that stand-in for hands-on practice and prints the environment variables to point the CLI at it. Nothing in it persists.
