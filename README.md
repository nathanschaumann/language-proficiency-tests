# Language Proficiency Practice Tests

Find out your Spanish speaking level before test day. Listening tests in Spanish, Portuguese and Russian and a Portuguese reading test are free and run in the browser. The 14-question Spanish speaking test costs $10 per sitting and is rated by Claude on the server.

Live at https://tests.nathanslanguagelearningapp.com. The old address (nschaumann.com/language-proficiency-tests/, served by GitHub Pages from this repo) forwards there: a short script at the top of every page's `<head>` sends the visitor to the same path on the new domain. The server strips that block, so it never runs on the new domain or locally.

Inspired by the ACTFL Proficiency Guidelines. Not affiliated with or endorsed by ACTFL; results are not official ratings.

## What is included

- **Listening** (free): Portuguese (35 passages), Spanish (25, five regional varieties), Russian (25), with audio. Each recording plays once.
- **Reading** (free): Portuguese (40 passages), five minutes each, forward only.
- **Speaking** ($10): a 14-question Spanish test with a self-assessment first, rated as a whole sample.
- **Results** page with the sittings saved in this browser, and a labeled sample graded speaking result.

See [METHOD.md](METHOD.md) for how passages were pitched to levels, how they were checked, and the limits.

## How paying works

1. "Start speaking test — $10" calls `POST /api/checkout`, which creates a Stripe Checkout Session with Managed Payments on (Stripe is merchant of record and handles sales tax/VAT; needs Managed Payments activated in the Stripe Dashboard) and sends the visitor to Stripe.
2. Stripe returns them to `speaking.html?session_id=...`. The page calls `POST /api/redeem`, which checks the session is paid and issues one test code per session (asking again returns the same code). The code is shown and kept in the browser.
3. After the 14 answers, `POST /api/grade` sends the code and the answers. The server builds the Claude request itself (prompts come from `content/prompts.json`, never from the browser), and marks the code spent only after a rating succeeds. If the grader fails, the answers are saved and the code stays usable.
4. `GET /api/code/<code>` reports unused / in progress / spent, so the code can be entered on another device to start the test, retry a failed rating, or see the result.

Codes, saved answers and results live in `DATA_DIR/codes.json` (atomic writes under a lock). Every `/api` route is rate-limited per IP. Logs carry the method, path and status only; codes, session ids and keys are never logged.

## Environment variables

| Variable | Required | What it is |
|---|---|---|
| `ANTHROPIC_API_KEY` | yes | Key used for grading. |
| `ANTHROPIC_WORKSPACE_ID` | no | Sent as the `anthropic-workspace-id` header when set. |
| `STRIPE_SECRET_KEY` | yes | A restricted key with Checkout Sessions write and Products/Prices write. |
| `STRIPE_PRICE_ID` | no | The $10 price. If unset, the server finds or creates a $10.00 USD one-time price for the product "Spanish speaking test" (lookup key `lpt_speaking_test_usd_1000`) and caches it. |
| `PUBLIC_BASE_URL` | yes in production | e.g. `https://tests.nathanslanguagelearningapp.com`; used for Stripe's return addresses. |
| `DATA_DIR` | yes in production | A persistent volume path for the code store. Default `./data` (gitignored). |
| `PORT` | set by Railway | Listen port. With `PORT` set the server binds 0.0.0.0, otherwise 127.0.0.1:8000. |
| `TRUST_PROXY` | no | `1` to take the client IP from `X-Forwarded-For` for rate limiting. Automatic on Railway. |

Nothing secret is in the code or the browser.

## Run it locally

    python3 server.py

Then open http://localhost:8000. Python 3 standard library only, no install step. Without Stripe and Anthropic keys the free tests work and the speaking test shows "not set up yet" on purchase.

Deploy: Railway (`Procfile`, `railpack.json`, `railway.json`, health check `/api/health`). Attach a volume and point `DATA_DIR` at it.

## Tests

- Server: `python3 -m unittest discover -s tests -p 'test_*.py'`. Stripe and Anthropic are faked; no network calls.
- Browser: `node tests/e2e.mjs` (needs Chrome). Runs the real server through `tests/fake_server.py` with faked Stripe and Anthropic, plays the Stripe page itself, and fails if any request leaves the local server. Audio is muted.

## Cost per sale

About $0.14 of Claude usage per graded sitting (Claude Opus 5, one rating call, list prices as of 2026-09-25), plus Stripe's fee (2.9% + $0.30 on a US card) and the Managed Payments fee (3.5%): about $0.94 on $10. About $8.92 left per sale before refunds. The price is tax-inclusive (product tax code `txcd_20060058`), so tax comes out of the $10.

## Where the content comes from

- Passages, questions and speaking prompts were written with Claude (Anthropic) and revised using blind AI rater checks.
- Audio is synthetic speech generated with ElevenLabs (elevenlabs.io).
- The score-to-level bands follow Tschirner, "Assessing Evidence of Validity and Reliability of the ACTFL Listening Proficiency Test (LPT)", ACE report 2023: https://www.actfl.org/uploads/files/general/Documents/assessments/acereports/LPT_Report_ACE_2023.pdf . No part of that report is included here. The branching rules and timings are this project's own choices.

## Licenses

- Code (html, js, css, server, tests): MIT, see [LICENSE](LICENSE).
- Passages, questions and prompts (`content/`): CC BY 4.0.
- Audio (`audio/`): generated with ElevenLabs; check their terms before reusing it.
