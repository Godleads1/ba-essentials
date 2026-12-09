# Architecture

How B & A Essentials ("banda") is put together: what runs where, what each app owns, how a
request moves through the system, and where new code goes. For the rules every change must
follow, read [AI_DEVELOPMENT_GUIDELINES.md](AI_DEVELOPMENT_GUIDELINES.md). Security detail is
in [SECURITY.md](SECURITY.md), the server in [DEPLOYMENT.md](DEPLOYMENT.md) and
[HOSTINGER.md](HOSTINGER.md), backups in [BACKUPS.md](BACKUPS.md).

## The product in one paragraph

Businesses ("organizations") subscribe to a plan and send requests ("tasks") for services from
a catalogue: logo work, documents, research and so on. Staff triage each request, scope it,
send a quote when it is outside the plan, assign a specialist, review the work and release it
to the client. Clients pay by Paystack (naira) or Flutterwave (international). Everything a
person does is written to an audit log they can see.

## What runs

One Django 5.2 project (Python 3.13) in Docker Compose on a Hostinger VPS, behind Cloudflare.

```
Browser ─▶ Cloudflare ─▶ Caddy (TLS, reverse proxy) ─▶ web (Gunicorn + Django)
                                                          │
                       ┌──────────────┬──────────────────┼──────────────┬───────────────┐
                       ▼              ▼                  ▼              ▼               ▼
                  PostgreSQL 17     Redis          ClamAV (virus    Cloudflare R2   Paystack /
                  (all data)    (cache, rate       scanning of     (private files, Flutterwave,
                                 limits)            uploads)        backups)        Termii, email
```

| Container (`deploy/docker-compose.yml`) | Job |
|---|---|
| `caddy` | HTTPS and the reverse proxy; static files are served by WhiteNoise inside `web` |
| `web` | Gunicorn running Django; `WEB_CONCURRENCY` workers (default 2) |
| `migrate` | Runs migrations once on each deploy, then exits |
| `db` | PostgreSQL 17 |
| `redis` | Cache and rate-limit counters |
| `clamav` | Scans every upload before it is stored |

Scheduled jobs live in `deploy/banda.cron` and run as Django management commands inside `web`.
Each one is safe to run twice.

| Schedule | Command | What it does |
|---|---|---|
| every minute | `process_outbox` | Sends waiting emails |
| every 15 min | `scan_files` | Re-scans files the scanner couldn't check at upload |
| hourly, :17 | `run_renewals` | Renewal invoices, grace period, pause and end of plans |
| hourly, :47 | `send_plan_reminders` | Nudges sign-ups who haven't chosen a plan |
| daily 01:00 | `run_backups` | Encrypted database and file backups |
| daily 01:41 | `run_retention` | Closes ended accounts; deletes data on the Privacy Policy schedule |
| monthly | `restore_check`, `send_monthly_summaries` | Proves a backup restores; client summaries |

## Code layout

```
config/          settings (base, local, test, test_postgres, staging, production), urls, Sentry
apps/<name>/     one Django app per business area (below)
templates/banda/ all HTML; auth/, app/ (clients), staff/, website/
static/banda/    CSS and JS; no inline scripts (CSP is script-src 'self')
deploy/          Compose file, Caddyfile, cron, server scripts
tests/           pytest suite; shared fixtures in tests/conftest.py
docs/            this file and the other guides
```

### The apps

| App | Owns |
|---|---|
| `accounts` | Users, one-time-code sign-in (email, SMS, WhatsApp via Termii), staff MFA, roles and permissions (`permissions.py`), the staff Team screen |
| `organizations` | Client businesses, memberships, team invitations, account managers, account flags, closing an account |
| `catalogue` | Services clients can request, versioned; which are available, scoping-only or unavailable |
| `tasks` | Requests and their life cycle. **`transitions.py` is the only place a task's status changes** |
| `quotes` | Quotes for work outside the plan; client approval |
| `reviews` | Deliverable versions, internal review, client revisions |
| `files` | Uploads: validation, virus scan, private storage on R2, who may see each file (`policy.py`) |
| `billing` | Plans, subscriptions, the monthly allowance, invoices, checkouts, provider webhooks, renewals, fees, plan reminders |
| `communications` | Client–staff messages, support threads, screening of staff messages for contact details |
| `operations` | The staff workspace: dashboard, queues, pipeline board, task detail and actions, client list, audit log |
| `reports` | Monthly client summaries |
| `website` | The public site's editable pages, SEO, images |
| `audit` | The audit log (`services.record`) and alerts on risky events |
| `core` | Shared pieces: middleware, errors, rate limits, idempotency, outbox, backups, retention, dates, the guided tour |

Inside an app the files follow one pattern:

| File | Holds | Rule |
|---|---|---|
| `models.py` | Tables | No business rules beyond field validation |
| `services.py` (or a module named for the job) | Business rules | Checks permissions, writes the audit log, raises `DomainError` subclasses |
| `views*.py` | HTTP | Read input, call a service, render or redirect; no business rules |
| `urls*.py` | Routes | `urls.py` staff or app, `urls_client.py` / `urls_public.py` / `urls_staff.py` when an app serves several audiences |
| `forms.py` | Input validation | |

Larger areas are split by job. `billing/services.py` re-exports `allowance.py`,
`payments.py`, `checkout.py` and `provider_events.py`, so `from apps.billing import services`
keeps working; import from the owning module in new code. `operations` views are split into
`views.py` (dashboard, task actions), `views_clients.py`, `views_queues.py` and
`views_audit.py`.

## How a request is handled

Every web request passes through the middleware in `config/settings/base.py`, in order:

1. `RequestIDMiddleware` tags the request for logs and Sentry.
2. Django security, static files, sessions, CSRF, auth and messages.
3. `SecurityHeadersMiddleware` sets CSP and the other headers.
4. `SessionValidationMiddleware` ends sessions whose credentials changed or that sat idle, and
   holds back users who haven't verified their email.
5. `StaffMFAEnforcementMiddleware` sends staff without MFA to set it up.
6. `PlanRequiredMiddleware` sends clients without a plan to choose one.

Then the view. Views never trust the browser: each one checks access on the server with a
decorator (`staff_required`, `staff_permission_required(CODE)`, `client_required`) and the
service checks again against the object itself (for example `can_view_task`).

Business rules raise a `DomainError` subclass from `apps/core/exceptions.py`
(`ValidationFailure`, `PermissionFailure`, `InvalidTransition`, `StaleState`, `RateLimited`,
and others). Their message is safe to show. Views catch them with
`handle_domain_error(request, exc, redirect_to=...)`, which shows the message and redirects.
`redirect_to` must be a full path when the page needs an ID; use `reverse(...)`.

## A request's life cycle

```
draft → submitted ─▶ triage ─▶ scoping ─▶ awaiting_client_approval ─┬─▶ ready_for_assignment  (plan covers it)
            │          │          ▲                                  ├─▶ awaiting_payment ─▶ ready_for_assignment
            │          │          └──────── quote rejected ──────────┘
            └──────────┴─▶ ready_for_assignment   (fast track: the plan covers it, no quote)

triage or scoping ─▶ needs_information ─▶ (client answers) ─▶ triage
ready_for_assignment ─▶ scoping   (staff move it back to scope it properly)

ready_for_assignment → assigned → in_progress → internal_review ─┬─▶ approved_for_release → delivered
                                                                 └─▶ rework_required → in_progress
delivered ─┬─▶ completed
           └─▶ revision_requested → in_progress

Open states ─▶ on_hold ─▶ (back where it was)     Open states ─▶ cancelled (clients only before work starts)
```

`apps/tasks/transitions.py` holds the allowed moves, who may make each one and what happens
alongside it (audit entry, notifications, allowance). Views and services call `transition(...)`;
nothing sets `task.status` directly. A move from a stale page raises `StaleState`.

## Money

- Prices are worked out on the server (`billing/pricing.py`); the browser never sends an amount.
- A checkout creates a `PaymentAttempt` and sends the client to the provider's hosted page;
  the address must be on the provider's allow-list.
- A payment counts only when confirmed by the provider: a signed webhook
  (`views_webhook.py` → `provider_events.process_webhook`) or a server-side check when the
  client returns (`confirm_on_return`). Each provider event is stored once, so a repeat does
  nothing.
- Outgoing calls to Paystack and Flutterwave share `apps.core.http.send_json`, which decides
  between "try again later" (`*Unavailable`) and "refused" (`*Error`).
- Amounts are stored in minor units (kobo, cents) everywhere.

## Things that happen later

- **Email** goes through the outbox: a service writes an `OutboxEvent` in the same database
  transaction as the change, and `process_outbox` sends it. A rolled-back change sends nothing.
- **Notifications** in the app are rows written alongside the change.
- **Alerts** to staff are raised by `apps/audit/alerts.py` when certain audit actions are
  recorded.

## Errors and monitoring

- Sentry (`config/sentry.py`) receives errors in production when `SENTRY_DSN` is set. `scrub()`
  drops cookies, headers, form and query data and variable values, and blanks email addresses
  and long numbers in messages, before anything leaves the server.
- UptimeRobot checks the home page and `/login/`; `/health/` answers `ok` only when the database
  responds.
- Every model change that matters to a person is in the audit log; staff see it at
  `/staff/audit/`, clients see their own.

## Tests

- `pytest` runs the suite on SQLite; `pytest --ds=config.settings.test_postgres` on PostgreSQL.
  CI runs both, plus ruff, a container build, a code scan and a secret scan.
- Shared fixtures are in `tests/conftest.py`: an organization with an owner and a member, a
  second organization, one user per staff role, a service version, a plan and subscription,
  task factories, and fakes for Paystack, Flutterwave and Termii.
- Network calls are always faked. Tests that need the real `_request` functions capture them
  at import, before the fixtures replace them.
- Some tests only mean something on PostgreSQL (row locks, backups). The backup and restore
  test is required to run in CI's PostgreSQL job.

## Where new code goes

| You are adding | Put it in |
|---|---|
| A rule about who may do what | `accounts/permissions.py` for staff roles; the app's `access.py` or service for object checks |
| A new task status or move | `tasks/models.py` and `tasks/transitions.py`, with tests for every role |
| A page for clients | the app's `views_client.py` / `urls_client.py`, template under `templates/banda/app/` |
| A page for staff | the app's `views_staff.py` / `urls_staff.py` (or `operations`), template under `templates/banda/staff/` |
| Something that runs on a schedule | a management command in the app, a line in `deploy/banda.cron`, and a check in `tests/test_deployment.py` |
| A call to an outside service | a small client module in the app that owns it, faked in `tests/conftest.py` |
| An email | an outbox event from the service, never sent inline from a view |
