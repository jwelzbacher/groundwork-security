# Groundwork billing

`billing/billing.py` is how invoices are kept. Zoho Invoice is the system of record, and `billing/README.md` is the setup and command reference. Read it before running anything.

This repository is public. Never commit client names, hourly rates, invoice data, bank details, or Zoho credentials, and never ask for a token or a secret to be pasted into the chat. Credentials arrive through environment variables (`ZOHO_CLIENT_ID`, `ZOHO_CLIENT_SECRET`, `ZOHO_REFRESH_TOKEN`, and the optional ones listed in the README). If they are missing, say which ones are missing and stop.

## Logging work

When told that work was completed, log it with `log`. Every entry needs a client, the date the work was done, the hours, and a description phrased the way the client should read it on the invoice. Take those from what was said. Do not invent hours, dates, descriptions, or clients, and do not round hours.

If the client, date, or hours are ambiguous, ask before logging. Match a client with `clients` first when the name is partial. When several entries arrive at once, send them as one JSON list through `log --file -` rather than one invocation per entry.

Show the resulting invoice summary after logging. An entry the command reports as already on the invoice was skipped on purpose; say so instead of logging it again. A line already on a draft changes through `edit` or `remove`, using the line numbers from `show`. Once an invoice has been sent, leave it alone and log further work for that month with `--supplemental`.

## Sending and getting paid

`month-end` previews and sends nothing. Run it that way first and present the preview. Email invoices only when explicitly asked to send them, and then pass `--send`.

Record a payment with `paid` only when told that the money arrived, using the amount, date, and reference given. Without an amount, the command records the full balance, so confirm the amount when it was not stated.

`portal-invite` sends a real email to the client. Run it only when asked.

## The website

`billing/publish_portal_page.py` writes `public/billing.html` and links it from the home page footer. Run it only when given the portal URL. Pass `--online-payments` only after a payment gateway is confirmed to be accepting payments.

Everything under `public/` is published. Merging a change there to `main` deploys the site through `.github/workflows/deploy-hosting.yml`, so say so when a pull request touches `public/`. Printouts and client documents belong in `collateral/` or `reports/`. Run `firebase deploy` by hand only when asked.

The checkout an agent starts with can be behind GitHub. Run `git fetch origin main` before saying what is or is not in the repository.
