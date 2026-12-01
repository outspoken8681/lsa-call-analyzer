# LSA Call Analyzer

Triple Take Marketing's dashboard for Google Local Services Ads leads. It pulls each client's leads, call recordings and message threads from the Google Ads API, transcribes calls with OpenAI `gpt-transcribe`, scores and summarizes every lead with OpenAI `gpt-4o-mini`, flags spam, and shows the results to the team and to each client through a portal.

Production runs on Railway at `lsa.tripletakemarketing.com` (behind Cloudflare) and deploys automatically from `main`.

## What it does

- **Sync:** every 2 hours, 8 AM to 8 PM Eastern, reads each active client's leads from the Google Ads API through Triple Take's manager account.
- **Transcribe and analyze:** phone leads are transcribed and labeled receptionist/caller; every lead gets a 1 to 5 score, a summary, the service requested and a spam likelihood.
- **Spam checks:** combines the AI read of the conversation, IPQS phone reputation and repeat callers across clients.
- **Rate in Google:** the team can send Google's "Rate this lead" survey from the lead page, pre-filled from the analysis.
- **Client portal:** each client sees only its own leads.
- **Alerts:** emails the team when OpenAI refuses work, leads get stuck, a sync fails or an account goes quiet.
- **Retention:** personal data is removed 13 months after a call; offboarded clients are deleted after 30 days.
- **Costs:** every paid API call (transcription, AI, phone checks) is recorded per client; the Costs page shows cost per client and per lead, and the team is emailed when OpenAI spend nears the monthly budget set there.

## Run it locally

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # fill in the values
uvicorn app.main:app --reload --port 8000
```

Keep `SYNC_ENABLED=false` locally so a local copy never syncs alongside production. Note that `.env` may point at the production database: there is no separate test database yet.

## Project structure

```
app/
  main.py           FastAPI routes, scheduler, sync pipeline, admin and portal pages
  ads_api.py        Google Ads API: leads, recordings, metrics, lead ratings
  transcriber.py    OpenAI gpt-transcribe + receptionist/caller labeling
  analyzer.py       OpenAI gpt-4o-mini lead analysis
  phone_lookup.py   IPQS caller reputation
  lead_feedback.py  "Rate this lead" answers and suggestions
  alerts.py         Problem checks and alert emails (Postmark)
  retention.py      13-month retention and offboarding deletion
  usage.py          Per-client API usage and cost records
  timeutil.py       Lead times: stored in UTC, shown in Eastern
  r2.py             Cloudflare R2 recording storage
  webhook.py        Per-client CRM webhook
  database.py       PostgreSQL (asyncpg)
  templates/        Jinja2 + Bootstrap 5 pages
scripts/
  seed_demo_account.py   Builds the synthetic demo client
```

## Deploying

Push to `main`; Railway builds the Dockerfile. A failed build leaves the previous version running without any visible error, so check the deploy:

```bash
railway deployment list --service lsa-call-analyzer
```

Railway blocks outbound SMTP on non-Pro plans, so all email goes through Postmark's HTTPS API. Cloudflare replaces 502/503/504 responses with its own error page, so handlers return 4xx for errors the user should see.
