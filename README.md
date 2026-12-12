# courier

> **Shared NauroLabs email/notification service.** Any project or agent POSTs a message; courier sends it via **Azure Communication Services (ACS) Email** using a managed identity. One ACS resource and one sender domain for the whole lab.

## Solution flow

A calling project supplies the email; courier decides whether it may be sent.
Provider acceptance is a receipt for submission, not proof it reached an inbox.

```mermaid
flowchart TD
    Project["Project submits an email"] --> Gate{"Request allowed and recipients on the list?"}
    Gate -->|No| Reject["Reject without sending"]
    Gate -->|Yes| Send["Submit to the email provider"]
    Send -->|Accepted| Receipt["Return an acceptance receipt to the caller"]
    Send -->|Failed| Error["Report the send failure"]
```

Follow the [send handler](app/function_app.py). The [architecture map](#architecture)
also shows the optional feedback path.

## Why this exists

NauroLabs had no way to send email. `courier` is the shared capability so projects don't each stand up their own mailer. It follows the [golden path](../.github/PLATFORM.md): managed identity (no connection strings in code), Bicep infra, App Insights, cost discipline.

First consumer: the personal **Copilot Dispatch** weekly newsletter (config lives in mindVault, delivery goes through courier).

## What it is / isn't

- **Is:** a small HTTP service (`POST /api/send`) backed by ACS Email, plus a lightweight feedback ledger. Server-to-server only, function-key auth, recipient allowlist.
- **Isn't:** a marketing/bulk platform, a template engine, or anything user-facing. Callers send ready-to-go HTML.

## API

### `POST /api/send?code=<function-key>` — send an email

```jsonc
{
  "to": "you@example.com",          // string or array
  "subject": "The Copilot Dispatch — Vol. I No. 2",
  "html": "<h1>…</h1>",             // HTML body
  "text": "plain text fallback",     // optional
  "cc": [],                          // optional
  "bcc": []                          // optional
}
```

Response: `{ "status": "Succeeded", "id": "<operation-id>" }`.

If ACS rejects or fails the send, courier returns `502` with a generic body and never echoes ACS error text, which can contain recipient or request data:

- `{ "error": "send failed", "requestId": "<request-id>" }` when the ACS call raises. The same request ID is logged with the exception type, HTTP status, and ACS error code.
- `{ "error": "send failed", "status": "Failed", "id": "<operation-id>" }` when ACS reports a terminal non-success status. The log records the status, operation ID, and ACS error code.

**Guardrails**
- Recipients must match `ALLOWED_RECIPIENTS` (comma-separated emails/domains). Anything else is rejected — courier is **not** an open relay.
- A `send` function-specific key is required. Store it as a secret in each caller (e.g. a GitHub Actions secret). Do not distribute the host key or the `recipients` function key to send-only callers.
- Supply the key either as `?code=` or in the `x-functions-key` header, not both.
- Each function key is limited to 10 send requests per rolling minute. Excess requests receive `429` with a `Retry-After` header; production limits are shared through Blob Storage.

### `/api/recipients?code=<function-key>` — inspect or manage the allowlist

Operator-only recipient allowlist management protected by the `recipients` function-specific key. `GET` shows the entries that `POST /api/send` enforces, so you can check what courier will accept without sending a test message. Normal send callers receive only the separate `send` function key; never give them a host key, because host keys authorize every function.

| Parameter | Description |
|---|---|
| `address` | Optional. A candidate recipient to test against the allowlist (max 320 chars) |

```jsonc
{
  "configured": true,
  "count": 2,
  "entries": ["you@example.com", "@example.org"],
  "check": { "address": "someone@example.org", "allowed": true }  // only when ?address= is given
}
```

`check` is omitted when no `address` is supplied.

`POST` adds an entry and `DELETE` removes an entry. Both require a JSON body with one email address, domain, or `@domain` entry:

```json
{ "address": "someone@example.org" }
```

Changes are stored in the Function's Blob Storage account and immediately used by subsequent sends. Until the first update, the `ALLOWED_RECIPIENTS` value is read from Azure Key Vault (locally, from `local.settings.json`); after an update, the persisted list is authoritative. In production the Function resolves a Key Vault reference using its managed identity, which has read-only access to the secret. Allowlist mutations require Blob Storage data access, as provisioned by `infrastructure/main.bicep`.

### `GET /api/feedback` — record a 👍/👎 vote (anonymous)
Embed these links in your HTML email. When a recipient clicks one, their vote is appended to a per-project append-blob in Azure Blob Storage and they see a simple confirmation page.

| Parameter | Description |
|---|---|
| `p` | Project name (`[a-z0-9][a-z0-9-]{0,31}`) |
| `v` | Verdict: `up` or `down` |
| `u` | The canonical URL of the email/page being rated (must start with `http://` or `https://`, max 2048 chars) |

Example links to embed in HTML:

```html
<a href="https://<functionHost>/api/feedback?p=dispatch&v=up&u=https%3A%2F%2Fyour-newsletter-url">👍</a>
<a href="https://<functionHost>/api/feedback?p=dispatch&v=down&u=https%3A%2F%2Fyour-newsletter-url">👎</a>
```

Returns an HTML confirmation page (200) or a 400/502 on error. No function key required — designed for recipient clicks.

Each client IP may record 10 votes per fixed one-minute window (aligned to the clock minute). Excess clicks receive `429` with a `Retry-After` header that counts down to the next window, and the vote is not recorded. The client IP comes from `X-Client-IP`, or from the last `X-Forwarded-For` entry, which the platform adds. Requests that have neither header share one bucket. If the limiter state is unavailable, the endpoint returns `503` and does not record the vote.

**What the limiter stores.** In production, there is one blob per client per minute in the Blob Storage `rate-limits` container: `rate-limits/feedback-<HMAC-SHA256(key, window start | client IP)>.json`. It contains only `{"count": n}`. It stores no IP address, no unkeyed hash of the IP and no vote time. Blob Storage still keeps each blob's own creation and last-modified times. The HMAC key comes from the optional `FEEDBACK_RATE_LIMIT_KEY` app setting. When that setting is absent, the key is derived from the existing `APPLICATIONINSIGHTS_CONNECTION_STRING` setting, so no new secret is required. If neither setting exists, each instance uses its own random key and counts votes separately. The key is never logged or stored. A storage lifecycle rule in `infrastructure/main.bicep` deletes these blobs once they are more than one day old. Lifecycle rules run about once a day, so a blob can remain for up to about two days. Locally, without storage, the counts are kept in memory for the current minute only.

### `GET /api/feedback/export?code=<function-key>&p=<project>` — export votes

Returns all recorded votes for a project as JSONL (`application/x-ndjson`), one JSON object per line:

```jsonc
{"project":"dispatch","verdict":"up","url":"https://…","ts":"2026-01-15T10:00:00+00:00"}
{"project":"dispatch","verdict":"down","url":"https://…","ts":"2026-01-15T11:23:00+00:00"}
```

Returns an empty body (200) when no votes have been recorded yet.

**Feedback storage** — votes are appended to `feedback/<project>.jsonl` in the Function's storage account using the managed identity (Storage Blob Data Owner). No separate database.

## Architecture

```
caller (project / GitHub Action)
   │  POST /api/send  (function key)
   ▼
Function App (Flex Consumption, Python)
   │  EmailClient(endpoint, DefaultAzureCredential)   ← user-assigned managed identity
   ▼
Azure Communication Services — Email (Azure-managed domain)
   →  donotreply@<guid>.azurecomm.net

email recipient
   │  GET /api/feedback?p=…&v=up|down&u=…  (anonymous click from email link)
   ▼
Function App
   │  BlobServiceClient(DefaultAzureCredential)  ← same managed identity
   ▼
Azure Blob Storage — feedback/<project>.jsonl  (append-blob, private)

caller (project / GitHub Action)
   │  GET /api/feedback/export?code=…&p=…  (function key)
   ▼
Function App → returns raw JSONL from the append-blob
```

## Infrastructure

`infrastructure/main.bicep` (resource-group scope, `courier-rg`) provisions:
- User-assigned managed identity
- Key Vault for the recipient allowlist, with managed-identity secret access
- Log Analytics + Application Insights (30-day retention, 1 GB/day cap)
- Storage account (Function host), with a lifecycle rule that deletes feedback rate-limit blobs after a day
- **Communication Services** + **Email Communication Services** + **Azure-managed domain** + `donotreply` sender
- Function App (Flex Consumption, Python 3.11)
- Role assignment: **Contributor** on the ACS resource → the managed identity (ACS Entra data-plane path)

Deploy: see [DEPLOY.md](./DEPLOY.md).

## Cost

ACS has **no monthly base fee**. Email is ~$0.00025/email + ~$0.00012/MB. A weekly newsletter to one inbox is **fractions of a cent/month**. Function runs on Flex Consumption free grant. Effective cost ≈ €0.

## Local dev

```powershell
cd app
cp local.settings.json.example local.settings.json   # fill ACS_ENDPOINT, SENDER_ADDRESS, ALLOWED_RECIPIENTS
func start
```
`az login` provides the credential locally (your account needs Contributor on the ACS resource). The local settings file uses environment settings directly; production resolves `ALLOWED_RECIPIENTS` from Key Vault.

The feedback endpoints use `AzureWebJobsStorage__accountName` to locate the storage account. `local.settings.json.example` ships with `"AzureWebJobsStorage": "UseDevelopmentStorage=true"` which routes to the [Azurite](https://learn.microsoft.com/en-us/azure/storage/common/storage-use-azurite) local emulator — start it alongside `func start` for end-to-end local feedback testing.

## Testing

```powershell
cd app
pip install pytest azure-functions azure-communication-email azure-identity azure-storage-blob
pytest tests/ -v
```

All feedback helpers and HTTP endpoints are unit-tested with mocked storage; no Azure resources required.

## Status

MVP scaffold. Not yet deployed — see [DEPLOY.md](./DEPLOY.md) for the one-time provisioning steps.
